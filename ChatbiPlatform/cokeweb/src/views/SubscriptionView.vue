<script setup lang="ts">
import { onMounted, reactive, ref, watch } from 'vue'
import PageHeader from '@/components/PageHeader.vue'
import { api } from '@/api/client'
import type {
  FavoriteRecord,
  SubscriptionChannel,
  SubscriptionCreatePayload,
  SubscriptionLogRecord,
  SubscriptionRecord,
  SubscriptionUpdatePayload,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = withDefaults(defineProps<{ active?: boolean }>(), { active: false })

const favorites = ref<FavoriteRecord[]>([])
const subscriptions = ref<SubscriptionRecord[]>([])
const loading = ref(false)
const submitting = ref(false)

const showForm = ref(false)
const editingId = ref<string | null>(null)
const form = reactive({
  sub_name: '',
  question: '',
  cron_expr: '0 9 * * *',
  channel_type: 'mock_webhook' as SubscriptionChannel,
  webhook_url: '',
  sign_secret: '',
  dsl_json_text: '',
  is_enabled: true,
})

const cronPresets = [
  { label: '每天 09:00', expr: '0 9 * * *' },
  { label: '工作日 09:00', expr: '0 9 * * 1-5' },
  { label: '每小时整点', expr: '0 * * * *' },
  { label: '每 5 分钟', expr: '*/5 * * * *' },
  { label: '每周一 09:00', expr: '0 9 * * 1' },
]

const channelOptions: Array<{ value: SubscriptionChannel; label: string }> = [
  { value: 'mock_webhook', label: 'Mock Webhook（本地接收槽）' },
  { value: 'wecom', label: '企业微信机器人' },
  { value: 'dingtalk', label: '钉钉机器人（HMAC 签名）' },
  { value: 'feishu', label: '飞书机器人' },
]

const logsForSub = ref<string | null>(null)
const logs = ref<SubscriptionLogRecord[]>([])
const logsLoading = ref(false)
const runningId = ref('')
const togglingId = ref('')

function formatTime(value?: string | null): string {
  if (!value) return '-'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value)
  return date.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}

function channelLabel(value: string): string {
  return channelOptions.find((item) => item.value === value)?.label || value
}

function snapshotHref(snapshotId: string | null): string {
  return snapshotId ? `#/snapshots/${encodeURIComponent(snapshotId)}` : '#'
}

function resetForm(): void {
  editingId.value = null
  form.sub_name = ''
  form.question = ''
  form.cron_expr = '0 9 * * *'
  form.channel_type = 'mock_webhook'
  form.webhook_url = ''
  form.sign_secret = ''
  form.dsl_json_text = ''
  form.is_enabled = true
}

function openCreate(prefill?: { question?: string; dsl_json?: Record<string, unknown> | null }): void {
  resetForm()
  if (prefill?.question) {
    form.question = prefill.question
    form.sub_name = prefill.question.slice(0, 30)
  }
  if (prefill?.dsl_json) {
    try {
      form.dsl_json_text = JSON.stringify(prefill.dsl_json, null, 2)
    } catch {
      form.dsl_json_text = ''
    }
  }
  showForm.value = true
}

function openEdit(sub: SubscriptionRecord): void {
  resetForm()
  editingId.value = sub.sub_id
  form.sub_name = sub.sub_name
  form.question = sub.question
  form.cron_expr = sub.cron_expr
  form.channel_type = (
    ['mock_webhook', 'wecom', 'dingtalk', 'feishu'].includes(sub.channel_type)
      ? sub.channel_type
      : 'mock_webhook'
  ) as SubscriptionChannel
  form.webhook_url = ''
  form.sign_secret = ''
  form.is_enabled = Boolean(sub.is_enabled)
  try {
    form.dsl_json_text = sub.dsl_json ? JSON.stringify(sub.dsl_json, null, 2) : ''
  } catch {
    form.dsl_json_text = ''
  }
  showForm.value = true
}

async function loadFavorites(): Promise<void> {
  try {
    favorites.value = await api.listFavorites()
  } catch (error) {
    showToast(`加载收藏失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  }
}

async function loadSubscriptions(): Promise<void> {
  try {
    subscriptions.value = await api.listSubscriptions()
  } catch (error) {
    showToast(`加载订阅失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  }
}

async function loadAll(): Promise<void> {
  loading.value = true
  try {
    await Promise.all([loadFavorites(), loadSubscriptions()])
  } finally {
    loading.value = false
  }
}

function loadSubscriptionDraft(): void {
  try {
    const raw = window.localStorage.getItem('chatbi:subscription-draft')
    if (!raw) return
    window.localStorage.removeItem('chatbi:subscription-draft')
    const draft = JSON.parse(raw) as { question?: string; dsl_json?: Record<string, unknown> | null }
    if (draft && draft.question) {
      openCreate(draft)
      showToast('已从问数结果带入问题与 DSL，请确认订阅配置')
    }
  } catch {
    // 草稿损坏时忽略
  }
}

async function submitForm(): Promise<void> {
  if (submitting.value) return
  const subName = form.sub_name.trim()
  const question = form.question.trim()
  const cronExpr = form.cron_expr.trim()
  if (!subName || !question || !cronExpr) {
    showToast('请填写订阅名称、问题与 Cron 表达式', 'error')
    return
  }
  let dslJson: Record<string, unknown> | null = null
  if (form.dsl_json_text.trim()) {
    try {
      const parsed = JSON.parse(form.dsl_json_text)
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        throw new Error('DSL 必须为 JSON 对象')
      }
      dslJson = parsed as Record<string, unknown>
    } catch (error) {
      showToast(`DSL JSON 格式非法：${error instanceof Error ? error.message : String(error)}`, 'error')
      return
    }
  }

  const payload: SubscriptionCreatePayload = {
    sub_name: subName,
    question,
    cron_expr: cronExpr,
    channel_type: form.channel_type,
    dsl_json: dslJson,
    is_enabled: form.is_enabled,
  }
  const webhook = form.webhook_url.trim()
  const signSecret = form.sign_secret.trim()
  if (webhook && webhook !== '******') payload.webhook_url = webhook
  if (signSecret && signSecret !== '******') payload.sign_secret = signSecret

  submitting.value = true
  try {
    if (editingId.value) {
      await api.updateSubscription(editingId.value, payload as SubscriptionUpdatePayload)
      showToast('订阅已更新')
    } else {
      await api.createSubscription(payload)
      showToast('订阅已创建')
    }
    showForm.value = false
    resetForm()
    await loadSubscriptions()
  } catch (error) {
    showToast(`保存订阅失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    submitting.value = false
  }
}

async function removeSubscription(sub: SubscriptionRecord): Promise<void> {
  if (!window.confirm(`确定删除订阅「${sub.sub_name}」吗？`)) return
  try {
    await api.deleteSubscription(sub.sub_id)
    showToast('订阅已删除')
    if (logsForSub.value === sub.sub_id) {
      logsForSub.value = null
      logs.value = []
    }
    await loadSubscriptions()
  } catch (error) {
    showToast(`删除订阅失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  }
}

async function toggleSubscription(sub: SubscriptionRecord): Promise<void> {
  if (togglingId.value) return
  togglingId.value = sub.sub_id
  try {
    const updated = await api.toggleSubscription(sub.sub_id)
    const index = subscriptions.value.findIndex((item) => item.sub_id === sub.sub_id)
    if (index >= 0) subscriptions.value.splice(index, 1, updated)
    showToast(updated.is_enabled ? '订阅已启用' : '订阅已停用')
  } catch (error) {
    showToast(`切换订阅状态失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    togglingId.value = ''
  }
}

async function runNow(sub: SubscriptionRecord): Promise<void> {
  if (runningId.value) return
  runningId.value = sub.sub_id
  try {
    const result = await api.runSubscriptionNow(sub.sub_id)
    if (result.success) {
      showToast(`测试推送完成：${result.row_count} 行，状态 ${result.push_status}`)
    } else {
      showToast(`测试推送失败：${result.error_msg || result.push_status}`, 'error')
    }
    await Promise.all([loadSubscriptions(), loadLogs(sub.sub_id)])
  } catch (error) {
    showToast(`测试推送失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    runningId.value = ''
  }
}

async function loadLogs(subId: string): Promise<void> {
  logsForSub.value = subId
  logsLoading.value = true
  try {
    logs.value = await api.listSubscriptionLogs(subId, 30)
  } catch (error) {
    logs.value = []
    showToast(`加载运行日志失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    logsLoading.value = false
  }
}

async function removeFavorite(fav: FavoriteRecord): Promise<void> {
  if (!window.confirm(`确定删除收藏「${fav.fav_name}」吗？`)) return
  try {
    await api.deleteFavorite(fav.fav_id)
    showToast('收藏已删除')
    await loadFavorites()
  } catch (error) {
    showToast(`删除收藏失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  }
}

function rerunFavorite(fav: FavoriteRecord): void {
  window.dispatchEvent(new CustomEvent('chatbi:ask-question', { detail: { question: fav.question } }))
  showToast('已跳转至智能问数并重新发起该问题')
}

onMounted(() => {
  if (props.active) {
    void loadAll()
    loadSubscriptionDraft()
  }
})

watch(
  () => props.active,
  (active) => {
    if (active) {
      void loadAll()
      loadSubscriptionDraft()
    }
  },
)
</script>

<template>
  <section class="space-y-5">
    <PageHeader
      title="收藏与定时推数订阅"
      description="统一管理常用问数收藏与定时推数订阅，后台任务严格复用归属用户的 RLS 与敏感列脱敏策略，为高频分析提供持续推送与结果回查。"
    >
      <button
        class="inline-flex items-center gap-1.5 rounded-xl border border-blue-200 bg-blue-50 px-3 py-2 text-xs font-medium text-blue-700 transition hover:bg-blue-100 disabled:opacity-50"
        :disabled="loading"
        @click="loadAll"
      >
        刷新数据
      </button>
    </PageHeader>

    <!-- 我的收藏 -->
    <div class="rounded-2xl border border-slate-200 bg-white p-4 shadow-card">
      <PageHeader compact title="我的收藏" description="沉淀高频问数与口径配置，点击即可在当前权限下重新取数。">
        <span class="text-xs text-slate-500">{{ favorites.length }} 条</span>
      </PageHeader>
      <div v-if="favorites.length === 0" class="rounded-xl border border-dashed border-slate-200 px-4 py-8 text-center text-xs text-slate-400">
        {{ loading ? '加载中…' : '暂无收藏，可在问数结果下方点击「收藏问数」' }}
      </div>
      <div v-else class="grid grid-cols-1 gap-3 lg:grid-cols-2">
        <div v-for="fav in favorites" :key="fav.fav_id" class="rounded-xl border border-slate-200 p-3.5 transition hover:border-blue-200 hover:shadow-sm">
          <div class="flex items-start justify-between gap-2">
            <div class="min-w-0">
              <div class="truncate text-sm font-semibold text-slate-800">{{ fav.fav_name }}</div>
              <div class="mt-1 line-clamp-2 text-xs leading-relaxed text-slate-500">{{ fav.question }}</div>
            </div>
            <span class="shrink-0 text-[10px] text-slate-400">{{ formatTime(fav.created_at) }}</span>
          </div>
          <div class="mt-3 flex items-center gap-2">
            <button
              class="rounded-lg border border-blue-200 bg-blue-50 px-2.5 py-1.5 text-[11px] font-medium text-blue-700 transition hover:bg-blue-100"
              @click="rerunFavorite(fav)"
            >
              立即重跑
            </button>
            <button
              class="rounded-lg border border-rose-200 bg-white px-2.5 py-1.5 text-[11px] font-medium text-rose-600 transition hover:bg-rose-50"
              @click="removeFavorite(fav)"
            >
              删除
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- 定时推数订阅 -->
    <div class="rounded-2xl border border-slate-200 bg-white p-4 shadow-card">
      <PageHeader compact title="定时推数订阅" description="支持快捷 Cron、多渠道接入与历史运行日志，异常推送结果可在下方回查。">
        <button
          class="inline-flex items-center gap-1.5 rounded-xl bg-blue-600 px-3 py-2 text-xs font-medium text-white transition hover:bg-blue-700"
          @click="openCreate()"
        >
          + 新建订阅
        </button>
      </PageHeader>

      <div v-if="showForm" class="mb-4 rounded-2xl border border-blue-200 bg-blue-50/40 p-4">
        <div class="mb-3 flex items-center justify-between">
          <div class="text-sm font-semibold text-slate-800">{{ editingId ? '编辑订阅' : '新建订阅' }}</div>
          <button class="text-xs text-slate-400 hover:text-slate-600" @click="showForm = false">关闭</button>
        </div>
        <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
          <label class="flex flex-col gap-1 text-xs text-slate-600">
            订阅名称
            <input v-model="form.sub_name" class="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm outline-none focus:border-blue-500" placeholder="如：每日持仓晨报" />
          </label>
          <label class="flex flex-col gap-1 text-xs text-slate-600">
            推送渠道
            <select v-model="form.channel_type" class="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm outline-none focus:border-blue-500">
              <option v-for="ch in channelOptions" :key="ch.value" :value="ch.value">{{ ch.label }}</option>
            </select>
          </label>
          <label class="flex flex-col gap-1 text-xs text-slate-600 md:col-span-2">
            自然语言问题
            <textarea v-model="form.question" rows="2" class="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm outline-none focus:border-blue-500" placeholder="如：查一下目前各产品的产品代码、产品名称和持仓份额" />
          </label>
          <label class="flex flex-col gap-1 text-xs text-slate-600">
            Cron 表达式
            <input v-model="form.cron_expr" class="rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-sm outline-none focus:border-blue-500" placeholder="0 9 * * *" />
          </label>
          <div class="flex flex-wrap items-end gap-1.5">
            <button
              v-for="preset in cronPresets"
              :key="preset.expr"
              class="rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-[11px] text-slate-600 transition hover:border-blue-300 hover:text-blue-700"
              :class="form.cron_expr === preset.expr ? 'border-blue-300 bg-blue-50 text-blue-700' : ''"
              @click="form.cron_expr = preset.expr"
            >
              {{ preset.label }}
            </button>
          </div>
          <label class="flex flex-col gap-1 text-xs text-slate-600">
            Webhook URL
            <input v-model="form.webhook_url" class="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm outline-none focus:border-blue-500" :placeholder="editingId ? '留空保持原 Webhook 不变（已加密存储）' : 'https://...'" />
          </label>
          <label class="flex flex-col gap-1 text-xs text-slate-600">
            签名密钥（可选）
            <input v-model="form.sign_secret" type="password" class="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm outline-none focus:border-blue-500" :placeholder="editingId ? '留空保持原密钥不变' : '钉钉加签密钥等'" />
          </label>
          <label class="flex flex-col gap-1 text-xs text-slate-600 md:col-span-2">
            DSL JSON（可选，留空将按问题重新解析；已带入口径时自动填充）
            <textarea v-model="form.dsl_json_text" rows="4" class="custom-scrollbar rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs outline-none focus:border-blue-500" placeholder='{"status":"READY","select":[...]}' />
          </label>
          <label class="flex items-center gap-2 text-xs text-slate-600">
            <input v-model="form.is_enabled" type="checkbox" class="h-4 w-4 rounded border-slate-300 text-blue-600" />
            创建后立即启用
          </label>
        </div>
        <div class="mt-4 flex items-center justify-end gap-2">
          <button class="rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs text-slate-600" @click="showForm = false">取消</button>
          <button
            :disabled="submitting"
            class="rounded-lg bg-blue-600 px-4 py-2 text-xs font-medium text-white transition hover:bg-blue-700 disabled:opacity-50"
            @click="submitForm"
          >
            {{ submitting ? '保存中…' : editingId ? '保存修改' : '创建订阅' }}
          </button>
        </div>
      </div>

      <div v-if="subscriptions.length === 0" class="rounded-xl border border-dashed border-slate-200 px-4 py-8 text-center text-xs text-slate-400">
        {{ loading ? '加载中…' : '暂无订阅，点击右上角「新建订阅」或在问数结果点击「设为定时订阅」' }}
      </div>
      <div v-else class="space-y-3">
        <div v-for="sub in subscriptions" :key="sub.sub_id" class="rounded-xl border border-slate-200 p-4 transition hover:border-blue-200 hover:shadow-sm">
          <div class="flex flex-wrap items-start justify-between gap-2">
            <div class="min-w-0">
              <div class="flex flex-wrap items-center gap-2">
                <span class="text-sm font-semibold text-slate-800">{{ sub.sub_name }}</span>
                <span
                  class="rounded-full border px-2 py-0.5 text-[10px] font-semibold"
                  :class="sub.is_enabled ? 'border-emerald-200 bg-emerald-50 text-emerald-700' : 'border-slate-200 bg-slate-100 text-slate-500'"
                >
                  {{ sub.is_enabled ? '已启用' : '已停用' }}
                </span>
                <span class="rounded-full border border-blue-100 bg-blue-50 px-2 py-0.5 text-[10px] text-blue-700">{{ channelLabel(sub.channel_type) }}</span>
                <span class="rounded-full bg-slate-100 px-2 py-0.5 font-mono text-[10px] text-slate-600">{{ sub.cron_expr }}</span>
              </div>
              <div class="mt-1.5 text-xs text-slate-500">{{ sub.question }}</div>
              <div class="mt-1.5 flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-slate-400">
                <span>Webhook：{{ sub.webhook_url_masked || sub.webhook_url || '未配置' }}</span>
                <span>最近运行：{{ formatTime(sub.last_run_at) }}</span>
                <span>最近状态：{{ sub.last_status || '-' }}</span>
              </div>
            </div>
            <div class="flex flex-wrap items-center gap-1.5">
              <button
                :disabled="runningId === sub.sub_id"
                class="rounded-lg border border-blue-200 bg-blue-50 px-2.5 py-1.5 text-[11px] font-medium text-blue-700 transition hover:bg-blue-100 disabled:opacity-50"
                @click="runNow(sub)"
              >
                {{ runningId === sub.sub_id ? '推送中…' : '立即测试推送' }}
              </button>
              <button
                :disabled="togglingId === sub.sub_id"
                class="rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-[11px] font-medium text-slate-600 transition hover:border-blue-300 hover:text-blue-700 disabled:opacity-50"
                @click="toggleSubscription(sub)"
              >
                {{ sub.is_enabled ? '停用' : '启用' }}
              </button>
              <button
                class="rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-[11px] font-medium text-slate-600 transition hover:border-blue-300 hover:text-blue-700"
                @click="openEdit(sub)"
              >
                编辑
              </button>
              <button
                class="rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-[11px] font-medium text-slate-600 transition hover:border-blue-300 hover:text-blue-700"
                @click="loadLogs(sub.sub_id)"
              >
                历史日志
              </button>
              <button
                class="rounded-lg border border-rose-200 bg-white px-2.5 py-1.5 text-[11px] font-medium text-rose-600 transition hover:bg-rose-50"
                @click="removeSubscription(sub)"
              >
                删除
              </button>
            </div>
          </div>

          <div v-if="logsForSub === sub.sub_id" class="custom-scrollbar mt-3 max-h-72 overflow-auto rounded-xl border border-slate-200 bg-slate-50/60">
            <div class="flex items-center justify-between border-b border-slate-200 px-3 py-2 text-[11px] font-semibold text-slate-600">
              <span>运行历史</span>
              <span class="text-slate-400">{{ logsLoading ? '加载中…' : `${logs.length} 条记录` }}</span>
            </div>
            <table class="min-w-full text-left text-[11px]">
              <thead class="bg-white text-slate-500">
                <tr>
                  <th class="px-3 py-2 font-medium">执行时间</th>
                  <th class="px-3 py-2 font-medium">触发</th>
                  <th class="px-3 py-2 font-medium">行数</th>
                  <th class="px-3 py-2 font-medium">状态</th>
                  <th class="px-3 py-2 font-medium">耗时</th>
                  <th class="px-3 py-2 font-medium">快照</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-slate-200/70">
                <tr v-for="log in logs" :key="log.run_id">
                  <td class="whitespace-nowrap px-3 py-2 text-slate-600">{{ formatTime(log.executed_at) }}</td>
                  <td class="px-3 py-2 text-slate-600">{{ log.trigger_type }}</td>
                  <td class="px-3 py-2 tabular-nums text-slate-700">{{ log.row_count }}</td>
                  <td class="px-3 py-2">
                    <span
                      class="rounded-full px-1.5 py-0.5 text-[10px] font-semibold"
                      :class="log.push_status === 'SUCCESS' ? 'bg-emerald-50 text-emerald-700' : 'bg-rose-50 text-rose-700'"
                    >
                      {{ log.push_status }}
                    </span>
                    <span v-if="log.error_msg" class="ml-1 text-rose-500">{{ log.error_msg }}</span>
                  </td>
                  <td class="px-3 py-2 tabular-nums text-slate-500">{{ log.latency_ms ?? '-' }} ms</td>
                  <td class="px-3 py-2">
                    <a
                      v-if="log.snapshot_id"
                      :href="snapshotHref(log.snapshot_id)"
                      class="font-medium text-blue-600 hover:text-blue-700 hover:underline"
                    >
                      查看快照
                    </a>
                    <span v-else class="text-slate-400">-</span>
                  </td>
                </tr>
                <tr v-if="logs.length === 0 && !logsLoading">
                  <td colspan="6" class="px-3 py-6 text-center text-slate-400">暂无运行日志</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>
