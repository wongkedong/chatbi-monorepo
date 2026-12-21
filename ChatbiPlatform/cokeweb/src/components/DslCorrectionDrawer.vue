<script setup lang="ts">
import { ref, watch } from 'vue'
import { api } from '@/api/client'
import type { AuditLogItem, DomainOut, DslDryRunResponse, GoldenSplit } from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = defineProps<{
  open: boolean
  log: AuditLogItem | null
}>()

const emit = defineEmits<{
  (event: 'update:open', value: boolean): void
  (event: 'saved'): void
}>()

const domains = ref<DomainOut[]>([])
const domainsLoaded = ref(false)
const dslText = ref('')
const domainId = ref('dom_product')
const split = ref<GoldenSplit>('TRAIN')
const tagsText = ref('')
const note = ref('')
const promoteToGolden = ref(false)
const promoteToFewShot = ref(false)
const validating = ref(false)
const saving = ref(false)
const validation = ref<DslDryRunResponse | null>(null)
const validationError = ref('')

function formatJson(value: unknown): string {
  if (value === null || value === undefined) return ''
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

function formatDateTime(value?: string | null): string {
  if (!value) return '-'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', { hour12: false })
}

function inferDomainId(question: string): string {
  if (['限额', '敞口限额', '使用率', '集中度'].some((word) => question.includes(word))) {
    return 'dom_limit'
  }
  if (['发行人', '评级', '信用', 'VaR', '风险价值'].some((word) => question.includes(word))) {
    return 'dom_credit_risk'
  }
  if (['成交', '交易台', '资金流', '台桌', '逐笔'].some((word) => question.includes(word))) {
    return 'dom_trade_flow'
  }
  return 'dom_product'
}

function resetDrawer(): void {
  const log = props.log
  if (!log) return
  const initialDsl = log.corrected_dsl_json || log.dsl || {}
  dslText.value = formatJson(initialDsl) || '{\n  "status": "READY",\n  "select": []\n}'
  const inferred = inferDomainId(log.question || '')
  domainId.value = inferred
  split.value = 'TRAIN'
  tagsText.value = ''
  note.value = ''
  promoteToGolden.value = false
  promoteToFewShot.value = false
  validation.value = null
  validationError.value = ''
}

async function loadDomains(): Promise<void> {
  if (domainsLoaded.value) return
  domainsLoaded.value = true
  try {
    domains.value = await api.listDomains()
  } catch {
    domains.value = []
    domainsLoaded.value = false
  }
}

watch(
  () => props.open,
  (open) => {
    if (open) {
      resetDrawer()
      void loadDomains()
    }
  },
)

watch(
  () => props.log?.log_id,
  () => {
    if (props.open) resetDrawer()
  },
)

function closeDrawer(): void {
  emit('update:open', false)
}

function parseDslText(): Record<string, unknown> | null {
  const raw = dslText.value.trim()
  if (!raw) {
    validationError.value = 'DSL JSON 不能为空'
    showToast('DSL JSON 不能为空', 'error')
    return null
  }
  try {
    const parsed = JSON.parse(raw) as unknown
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      validationError.value = 'DSL 必须为 JSON 对象'
      showToast('DSL 必须为 JSON 对象', 'error')
      return null
    }
    validationError.value = ''
    return parsed as Record<string, unknown>
  } catch (error) {
    validationError.value = `JSON 语法错误：${error instanceof Error ? error.message : String(error)}`
    showToast(validationError.value, 'error')
    return null
  }
}

async function validateDsl(): Promise<DslDryRunResponse | null> {
  if (!props.log) return null
  const parsed = parseDslText()
  if (!parsed) return null
  validating.value = true
  validationError.value = ''
  try {
    const result = await api.validateAuditDsl(props.log.log_id, {
      dsl_json: parsed,
      sample_user: 'admin',
    })
    validation.value = result
    if (!result.valid) {
      validationError.value = result.error || 'DSL 试编译未通过'
      showToast(`试编译失败：${validationError.value}`, 'error')
    } else {
      showToast('干跑试编译通过，SQL 预览已生成')
    }
    return result
  } catch (error) {
    validationError.value = error instanceof Error ? error.message : String(error)
    validation.value = null
    showToast(`试编译失败：${validationError.value}`, 'error')
    return null
  } finally {
    validating.value = false
  }
}

function formatDsl(): void {
  const parsed = parseDslText()
  if (!parsed) return
  dslText.value = JSON.stringify(parsed, null, 2)
  validation.value = null
}

async function handleAnnotate(): Promise<void> {
  if (!props.log || saving.value) return
  const parsed = parseDslText()
  if (!parsed) return
  if (!validation.value?.valid) {
    const checked = await validateDsl()
    if (!checked?.valid) return
  }
  if (!promoteToGolden.value && !promoteToFewShot.value) {
    showToast('请至少勾选沉淀至黄金集或同步为 Few-Shot 之一', 'error')
    return
  }
  saving.value = true
  try {
    const tags = tagsText.value
      .split(/[,，]/)
      .map((item) => item.trim())
      .filter(Boolean)
    const result = await api.annotateAudit(props.log.log_id, {
      annotation_status: 'CORRECTED',
      corrected_dsl_json: parsed,
      promote_to_golden: promoteToGolden.value,
      promote_to_few_shot: promoteToFewShot.value,
      domain_id: domainId.value || null,
      split: split.value,
      tags,
      note: note.value.trim() || null,
    })
    showToast(
      `标注已保存${result.golden_case_id ? '并沉淀至黄金集' : ''}${result.few_shot_id ? ' / Few-Shot' : ''}`,
    )
    emit('saved')
    closeDrawer()
  } catch (error) {
    showToast(`保存标注失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <div
    v-if="open && log"
    class="fixed inset-0 z-50 flex justify-end bg-slate-900/40 backdrop-blur-[1px]"
    @click.self="closeDrawer"
  >
    <aside class="flex h-full w-full max-w-5xl flex-col bg-white shadow-2xl">
      <header class="flex items-center justify-between gap-4 border-b border-slate-200 px-5 py-4">
        <div class="min-w-0">
          <div class="flex flex-wrap items-center gap-2">
            <h3 class="text-base font-semibold text-slate-900">在线校正 Bad Case</h3>
            <span class="rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 font-mono text-[11px] text-slate-500">
              #{{ log.log_id }}
            </span>
            <span class="rounded-full border border-blue-200 bg-blue-50 px-2 py-0.5 text-[11px] font-medium text-blue-700">
              {{ log.model_version || 'base-27b' }} · {{ log.prompt_mode || 'FULL' }}
            </span>
          </div>
          <p class="mt-1 text-xs text-slate-500">
            左侧查看原问句与底层 SQL/错误详情，右侧修正 DSL 后干跑试编译，再一键沉淀至黄金集或 Few-Shot。
          </p>
        </div>
        <button
          class="rounded-lg border border-slate-200 px-3 py-1.5 text-xs font-medium text-slate-600 hover:text-slate-900"
          @click="closeDrawer"
        >
          关闭
        </button>
      </header>

      <div class="custom-scrollbar flex-1 space-y-4 overflow-y-auto p-5">
        <div class="grid grid-cols-1 gap-4 lg:grid-cols-2">
          <section class="space-y-3 rounded-2xl border border-slate-200 bg-slate-50/70 p-4">
            <div>
              <div class="mb-1 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                原问句
              </div>
              <div class="text-sm font-medium leading-relaxed text-slate-800">{{ log.question }}</div>
            </div>
            <div class="grid grid-cols-2 gap-2 text-[11px] text-slate-500">
              <div>状态：<span class="font-medium text-slate-700">{{ log.status }}</span></div>
              <div>用户：<span class="font-medium text-slate-700">{{ log.user_id }}</span></div>
              <div>耗时：<span class="font-medium text-slate-700">{{ log.duration_ms ?? '-' }} ms</span></div>
              <div>时间：<span class="font-medium text-slate-700">{{ formatDateTime(log.created_at) }}</span></div>
              <div>反馈：<span class="font-medium text-slate-700">{{ log.user_feedback || '未反馈' }}</span></div>
              <div>Token：<span class="font-medium text-slate-700">{{ log.prompt_tokens ?? '-' }}</span></div>
            </div>
            <div v-if="log.error_message">
              <div class="mb-1 text-[11px] font-semibold uppercase tracking-wider text-rose-500">
                错误详情
              </div>
              <pre class="max-h-32 overflow-auto rounded-xl border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">{{ log.error_message }}</pre>
            </div>
            <div v-if="log.answer_summary">
              <div class="mb-1 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                原摘要
              </div>
              <div class="whitespace-pre-wrap rounded-xl border border-slate-200 bg-white p-3 text-xs leading-relaxed text-slate-600">
                {{ log.answer_summary }}
              </div>
            </div>
            <div>
              <div class="mb-1 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                原 Compiled SQL
              </div>
              <pre class="max-h-48 overflow-auto rounded-xl bg-slate-900 p-3 text-xs leading-relaxed text-slate-100">{{ log.compiled_sql || '（未执行 SQL）' }}</pre>
            </div>
            <div>
              <div class="mb-1 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                原 DSL
              </div>
              <pre class="max-h-56 overflow-auto rounded-xl bg-slate-900 p-3 text-xs leading-relaxed text-emerald-200">{{ formatJson(log.dsl) || '（无 DSL）' }}</pre>
            </div>
          </section>

          <section class="flex min-h-[420px] flex-col gap-3">
            <div class="flex items-center justify-between gap-2">
              <div class="text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                修正后的 JSON DSL
              </div>
              <div class="flex items-center gap-2">
                <button
                  class="rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-600 hover:text-slate-900"
                  @click="formatDsl"
                >
                  格式化
                </button>
                <button
                  class="inline-flex items-center gap-1.5 rounded-lg border border-blue-600 bg-blue-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-60"
                  :disabled="validating"
                  @click="validateDsl"
                >
                  {{ validating ? '试编译中…' : '干跑试编译 SQL' }}
                </button>
              </div>
            </div>
            <textarea
              v-model="dslText"
              spellcheck="false"
              class="custom-scrollbar min-h-[240px] flex-1 resize-y rounded-xl border border-slate-300 bg-slate-950 p-3 font-mono text-xs leading-relaxed text-emerald-200 focus:border-blue-500 focus:outline-none"
            />
            <div v-if="validationError" class="rounded-xl border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">
              <span class="font-semibold">校验失败：</span>{{ validationError }}
            </div>
            <div v-if="validation" class="rounded-xl border p-3 text-xs" :class="validation.valid ? 'border-emerald-200 bg-emerald-50 text-emerald-800' : 'border-rose-200 bg-rose-50 text-rose-700'">
              <div class="flex flex-wrap items-center gap-2 font-semibold">
                <span>{{ validation.valid ? '干跑校验通过' : '干跑校验未通过' }}</span>
                <span v-if="validation.valid" class="rounded-full border border-emerald-300 bg-white px-2 py-0.5 font-mono text-[10px] text-emerald-700">
                  {{ validation.dialect }} · {{ validation.datasource_id }}
                </span>
              </div>
              <pre
                v-if="validation.valid"
                class="custom-scrollbar mt-2 max-h-56 overflow-auto rounded-lg bg-slate-900 p-3 text-[11px] leading-relaxed text-slate-100"
              >{{ validation.compiled_sql }}</pre>
              <div v-else class="mt-1">{{ validation.error }}</div>
            </div>
          </section>
        </div>

        <section class="rounded-2xl border border-slate-200 bg-white p-4">
          <div class="mb-3 text-sm font-semibold text-slate-800">沉淀设置</div>
          <div class="flex flex-wrap items-center gap-4">
            <label class="inline-flex items-center gap-2 text-xs text-slate-700">
              <input v-model="promoteToGolden" type="checkbox" class="h-4 w-4 rounded border-slate-300 text-blue-600" />
              沉淀至黄金标注集
            </label>
            <label class="inline-flex items-center gap-2 text-xs text-slate-700">
              <input v-model="promoteToFewShot" type="checkbox" class="h-4 w-4 rounded border-slate-300 text-blue-600" />
              同步为 Few-Shot
            </label>
          </div>
          <div class="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <label class="block text-xs text-slate-600">
              <span class="mb-1 block font-medium">业务域</span>
              <select
                v-model="domainId"
                class="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-2 text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
              >
                <option v-if="!domains.length" :value="domainId">{{ domainId }}</option>
                <option v-for="domain in domains" :key="domain.domain_id" :value="domain.domain_id">
                  {{ domain.domain_name }}（{{ domain.domain_id }}）
                </option>
              </select>
            </label>
            <label class="block text-xs text-slate-600">
              <span class="mb-1 block font-medium">黄金集切分</span>
              <select
                v-model="split"
                class="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-2 text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
              >
                <option value="TRAIN">TRAIN（微调训练）</option>
                <option value="EVAL">EVAL（回归评测）</option>
              </select>
            </label>
            <label class="block text-xs text-slate-600">
              <span class="mb-1 block font-medium">标签（逗号分隔）</span>
              <input
                v-model="tagsText"
                class="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-2 text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
                placeholder="badcase, 持仓"
              />
            </label>
            <label class="block text-xs text-slate-600">
              <span class="mb-1 block font-medium">备注</span>
              <input
                v-model="note"
                class="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-2 text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
                placeholder="校正说明"
              />
            </label>
          </div>
        </section>
      </div>

      <footer class="flex items-center justify-end gap-3 border-t border-slate-200 px-5 py-3">
        <button
          class="rounded-lg border border-slate-200 bg-white px-4 py-2 text-xs font-medium text-slate-600 hover:text-slate-900"
          @click="closeDrawer"
        >
          取消
        </button>
        <button
          class="inline-flex items-center gap-2 rounded-lg bg-blue-600 px-4 py-2 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-60"
          :disabled="saving || validating"
          @click="handleAnnotate"
        >
          {{ saving ? '保存中…' : '保存标注并沉淀' }}
        </button>
      </footer>
    </aside>
  </div>
</template>
