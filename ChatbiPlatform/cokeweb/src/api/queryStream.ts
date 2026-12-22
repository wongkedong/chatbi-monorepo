import { streamSSE } from './sse'
import type {
  AlternativeInterpretation,
  CaliberCard,
  ChartSpec,
  DegradedPoolInfo,
  ExecutionStep,
  ExecutionTrace,
  RecallTracePayload,
  RoleClarifyOption,
  StageEventPayload,
  StreamSummaryChunkPayload,
  StreamSummaryDonePayload,
  StreamSummaryStartPayload,
  SummaryState,
} from './types'

export type StageStep =
  | 'PARSING_DSL'
  | 'COMPILING_SQL'
  | 'EXECUTING_SQL'
  | 'ANALYZING_SANDBOX'
  | 'GENERATING_SUMMARY'

export type StreamStagePayload = StageEventPayload

export interface StageFlowDefinition {
  step_key: string
  step_index: number
  title: string
}

export const STAGE_FLOW_DEFINITIONS: StageFlowDefinition[] = [
  { step_key: 'SEMANTIC_PARSE', step_index: 1, title: '理解问题与上下文' },
  { step_key: 'ROUTE_AND_GUARD', step_index: 2, title: '锁定数据表与防错路由' },
  { step_key: 'CALIBER_AND_AUTH', step_index: 3, title: '校验时间基准与数据权限' },
  { step_key: 'DATA_EXECUTION', step_index: 4, title: '安全执行数仓查询' },
  { step_key: 'VISUAL_AND_EXPLAIN', step_index: 5, title: '生成图表与白盒解读' },
]

const LEGACY_STEP_TO_KEY: Record<string, string> = {
  PARSING_DSL: 'SEMANTIC_PARSE',
  COMPILING_SQL: 'ROUTE_AND_GUARD',
  EXECUTING_SQL: 'DATA_EXECUTION',
  ANALYZING_SANDBOX: 'DATA_EXECUTION',
  GENERATING_SUMMARY: 'VISUAL_AND_EXPLAIN',
}

export function createInitialSummaryState(): SummaryState {
  return {
    phase: 'idle',
    rlsScopeText: '',
    aggregationScope: '',
    totalRows: null,
    displayedRows: null,
    isTruncated: false,
    summaryMode: '',
    verified: false,
    latencyMs: 0,
    sentences: [],
    text: '',
  }
}

export function createInitialExecutionSteps(): ExecutionStep[] {
  return STAGE_FLOW_DEFINITIONS.map((item) => ({
    step_key: item.step_key,
    step_index: item.step_index,
    title: item.title,
    status: 'pending',
    summary: '',
    message: '',
    latency_ms: 0,
    branch_badge: null,
    detail_tags: [],
    rewritten_question: null,
    recall_trace: null,
  }))
}

function normalizeStageStatus(raw: unknown): ExecutionStep['status'] {
  const value = String(raw || 'running').trim().toLowerCase()
  if (value === 'done' || value === 'branch') return value
  if (value === 'error' || value === 'failed') return 'error'
  return 'running'
}

/** 将后端 `event: stage` 富负载合并进当前消息的 executionSteps（就地更新）。 */
export function applyStageEvent(
  steps: ExecutionStep[],
  payload: StreamStagePayload,
): ExecutionStep | null {
  const stepKey =
    String(payload.step_key || '').trim() ||
    LEGACY_STEP_TO_KEY[String(payload.step || '').trim()] ||
    String(payload.step || '').trim()
  if (!stepKey) return null
  let target = steps.find((item) => item.step_key === stepKey)
  if (!target) {
    const definition = STAGE_FLOW_DEFINITIONS.find((item) => item.step_key === stepKey)
    target = {
      step_key: stepKey,
      step_index: Number(payload.step_index ?? definition?.step_index ?? steps.length + 1),
      title: String(payload.title || definition?.title || stepKey),
      status: 'pending',
      summary: '',
      message: '',
      latency_ms: 0,
      branch_badge: null,
      detail_tags: [],
      rewritten_question: null,
      recall_trace: null,
    }
    steps.push(target)
    steps.sort((a, b) => a.step_index - b.step_index)
  }
  const status = normalizeStageStatus(payload.status)
  target.title = String(payload.title || target.title)
  target.status = status
  const summary = String(payload.summary ?? payload.message ?? '')
  if (summary) {
    target.summary = summary
    target.message = String(payload.message ?? summary)
  }
  const latency = Number(payload.latency_ms)
  if (Number.isFinite(latency)) target.latency_ms = Math.max(0, Math.round(latency))
  if (payload.branch_badge !== undefined) {
    target.branch_badge = payload.branch_badge ? String(payload.branch_badge) : null
  }
  if (Array.isArray(payload.detail_tags)) {
    target.detail_tags = payload.detail_tags.map((tag) => String(tag)).filter(Boolean)
  }
  if (payload.rewritten_question !== undefined) {
    const rewritten = String(payload.rewritten_question ?? '').trim()
    if (rewritten) target.rewritten_question = rewritten
  }
  const stageRecallTrace =
    payload.recall_trace ||
    (payload.execution_trace && typeof payload.execution_trace === 'object'
      ? payload.execution_trace.recall_trace
      : null)
  if (stageRecallTrace && typeof stageRecallTrace === 'object') {
    target.recall_trace = stageRecallTrace
  }
  if (status === 'running' && !target.started_at) {
    target.started_at = Date.now()
  }
  return target
}

/** 流结束时兜底收口：将所有仍处于 running 的步骤转为完成或异常态。 */
export function finalizeExecutionSteps(
  steps: ExecutionStep[],
  outcome: 'done' | 'error' | 'aborted',
): void {
  for (const step of steps) {
    if (step.status !== 'running') continue
    step.status = outcome === 'done' ? 'done' : 'error'
    if (!step.summary) step.summary = step.message || (outcome === 'aborted' ? '已中止' : '')
  }
}

export interface StreamClarifyPayload {
  trace_id: string
  status: 'NEED_CLARIFICATION' | 'OUT_OF_SCOPE' | string
  message: string
  session_id?: string | null
  turn_index?: number | null
  intent_type?: string
  change_notes?: string[]
  cache_hit?: boolean
}

export interface StreamRoleClarificationPayload {
  trace_id: string
  status: 'NEED_ROLE_CLARIFICATION' | string
  entity_value: string
  message: string
  role_options: RoleClarifyOption[]
  session_id?: string | null
  turn_index?: number | null
  intent_type?: string
  change_notes?: string[]
  cache_hit?: boolean
}

export interface StreamMaintenanceDegradedPayload {
  trace_id: string
  status: 'MAINTENANCE_DEGRADED' | string
  message: string
  degraded_pools: DegradedPoolInfo[]
  session_id?: string | null
  turn_index?: number | null
  intent_type?: string
  change_notes?: string[]
  cache_hit?: boolean
}

export interface ZeroResultReason {
  type?: string
  message?: string
  stage?: string
  status?: string
  [key: string]: unknown
}

export interface ZeroResultSuggestedAction {
  action?: string
  label?: string
  description?: string
  patched_dsl?: Record<string, unknown> | null
  [key: string]: unknown
}

export interface ZeroResultDiagnosis {
  reasons?: ZeroResultReason[]
  suggested_actions?: ZeroResultSuggestedAction[]
  [key: string]: unknown
}

export interface AmbiguousCandidate {
  code: string
  name?: string
  score?: number
  [key: string]: unknown
}

export interface AmbiguousFilter {
  filter_index: number
  pool_id: string
  target_code_pool_id: string
  raw_value: string
  candidates: AmbiguousCandidate[]
  [key: string]: unknown
}

export interface StreamDisambiguatePayload {
  trace_id: string
  message: string
  ambiguous_filters: AmbiguousFilter[]
  pending_dsl: Record<string, unknown>
  session_id?: string | null
  turn_index?: number | null
  intent_type?: string
  change_notes?: string[]
  cache_hit?: boolean
}

export interface StreamResultPayload {
  trace_id: string
  is_truncated?: boolean
  snapshot_id?: string | null
  caliber_card: CaliberCard | null
  columns: string[]
  rows: Record<string, unknown>[]
  row_count: number
  debug_sql: string
  dsl_json: Record<string, unknown> | null
  zero_result_diagnosis?: ZeroResultDiagnosis | null
  session_id?: string | null
  turn_index?: number | null
  intent_type?: string
  change_notes?: string[]
  masked_columns?: string[]
  corrected_s2sql?: string | null
  parsed_s2sql?: string | null
  sc_consensus_score?: number | null
  rule_corrections?: string[]
  engine_mode?: string
  sc_votes?: number
  cache_hit?: boolean
  chart_spec?: ChartSpec | null
  analysis_mode?: string
  sandbox_code?: string | null
  insights?: string[]
  base_fetch_dsl?: Record<string, unknown> | null
  rewritten_question?: string | null
  alternative_interpretations?: AlternativeInterpretation[]
  recall_trace?: RecallTracePayload | null
  execution_trace?: ExecutionTrace | null
}

export interface StreamDonePayload {
  trace_id: string
  latency_ms: number
  exec_status: string
  session_id?: string | null
  turn_index?: number | null
  engine_mode?: string
  sc_votes?: number
}

export interface StreamErrorPayload {
  trace_id: string
  code: string
  message: string
  session_id?: string | null
  turn_index?: number | null
  intent_type?: string
  change_notes?: string[]
  cache_hit?: boolean
}

export interface AskStreamHandlers {
  onStage?: (payload: StreamStagePayload) => void
  onClarify?: (payload: StreamClarifyPayload) => void
  onRoleClarification?: (payload: StreamRoleClarificationPayload) => void
  onDisambiguate?: (payload: StreamDisambiguatePayload) => void
  onMaintenanceDegraded?: (payload: StreamMaintenanceDegradedPayload) => void
  onResult?: (payload: StreamResultPayload) => void
  onSummaryStart?: (payload: StreamSummaryStartPayload) => void
  onSummaryChunk?: (payload: StreamSummaryChunkPayload) => void
  onSummaryDone?: (payload: StreamSummaryDonePayload) => void
  onSummaryDelta?: (delta: string) => void
  onDone?: (payload: StreamDonePayload) => void
  onError?: (payload: StreamErrorPayload) => void
}

export interface AskStreamOptions {
  force_engine_mode?: 'DSL' | 'S2SQL' | 'AUTO' | null
  force_sc_votes?: number | null
}

/** 调用 cokecatalog SSE 流式问数接口（支持多轮 session_id 与 Phase 8 双引擎调试开关）。 */
export function askStream(
  question: string,
  handlers: AskStreamHandlers,
  signal?: AbortSignal,
  sessionId?: string | null,
  options?: AskStreamOptions,
): Promise<void> {
  const payload: Record<string, unknown> = { question }
  if (sessionId) payload.session_id = sessionId
  if (options?.force_engine_mode) {
    payload.force_engine_mode = options.force_engine_mode
  }
  if (options?.force_sc_votes !== undefined && options?.force_sc_votes !== null) {
    payload.force_sc_votes = options.force_sc_votes
  }
  return streamSSE({
    url: '/api/v1/query/ask/stream',
    payload,
    signal,
    handlers: {
      stage: (data) => handlers.onStage?.(data as StreamStagePayload),
      clarify: (data) => handlers.onClarify?.(data as StreamClarifyPayload),
      role_clarification: (data) =>
        handlers.onRoleClarification?.(data as StreamRoleClarificationPayload),
      disambiguate: (data) =>
        handlers.onDisambiguate?.(data as StreamDisambiguatePayload),
      maintenance_degraded: (data) =>
        handlers.onMaintenanceDegraded?.(data as StreamMaintenanceDegradedPayload),
      result: (data) => handlers.onResult?.(data as StreamResultPayload),
      summary_start: (data) =>
        handlers.onSummaryStart?.(data as StreamSummaryStartPayload),
      summary_chunk: (data) =>
        handlers.onSummaryChunk?.(data as StreamSummaryChunkPayload),
      summary_done: (data) =>
        handlers.onSummaryDone?.(data as StreamSummaryDonePayload),
      summary_delta: (data) => {
        const delta = (data as { delta?: unknown }).delta
        if (typeof delta === 'string') handlers.onSummaryDelta?.(delta)
      },
      done: (data) => handlers.onDone?.(data as StreamDonePayload),
      error: (data) => handlers.onError?.(data as StreamErrorPayload),
    },
  })
}

export interface RerunDslPayload {
  dsl: Record<string, unknown>
  source_trace_id?: string
  reason?: 'DISAMBIGUATE' | 'CAPSULE_EDIT' | 'ZERO_RESULT_FIX' | string
  session_id?: string | null
}

/** 免 LLM 确定性重查接口（SSE）。 */
export function rerunDsl(
  payload: RerunDslPayload,
  handlers: AskStreamHandlers,
  signal?: AbortSignal,
): Promise<void> {
  return streamSSE({
    url: '/api/v1/query/rerun-dsl',
    payload,
    signal,
    handlers: {
      maintenance_degraded: (data) =>
        handlers.onMaintenanceDegraded?.(data as StreamMaintenanceDegradedPayload),
      result: (data) => handlers.onResult?.(data as StreamResultPayload),
      summary_delta: (data) => {
        const delta = (data as { delta?: unknown }).delta
        if (typeof delta === 'string') handlers.onSummaryDelta?.(delta)
      },
      done: (data) => handlers.onDone?.(data as StreamDonePayload),
      error: (data) => handlers.onError?.(data as StreamErrorPayload),
    },
  })
}
