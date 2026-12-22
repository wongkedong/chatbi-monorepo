import type { components } from './schema'

type Schemas = components['schemas']

export type UserInfo = Schemas['UserInfo']
export type AuthUser = Schemas['AuthUser']
export type TokenResponse = Schemas['TokenResponse']
export type MockLoginRequest = Schemas['MockLoginRequest']
export type AskRequest = Schemas['AskRequest']
export type AskResponse = Schemas['AskResponse']
export type AuditLogItem = Schemas['AuditLogItem']
export type FeedbackRequest = Schemas['FeedbackRequest']
export type FeedbackResponse = Schemas['FeedbackResponse']
/* ----------------------------- Phase 10C：召回白盒轨迹 ----------------------------- */
export type RecallTraceEntity = Schemas['RecallTraceEntity']
export type RecallTraceFieldGroup = Schemas['RecallTraceFieldGroup']
export type RecallTraceField = Schemas['RecallTraceField']
export type RecallTraceValueGrounding = Schemas['RecallTraceValueGrounding']
export type RecallTraceBusinessRule = Schemas['RecallTraceBusinessRule']
export type RecallTraceFilteredNoise = Schemas['RecallTraceFilteredNoise']
export type RecallTracePayload = Schemas['RecallTracePayload']
export type ExecutionTrace = Schemas['ExecutionTrace']
export type DeleteResponse = Schemas['DeleteResponse']
export type SyncAIResponse = Schemas['SyncAIResponse']
export type FieldPoolCreate = Schemas['FieldPoolCreate']
export type FieldPoolUpdate = Schemas['FieldPoolUpdate']
export type FieldPoolOut = Schemas['FieldPoolOut']
export type DataObjectCreate = Schemas['DataObjectCreate']
export type DataObjectUpdate = Schemas['DataObjectUpdate']
export type DataObjectOut = Schemas['DataObjectOut']
export type DryRunResponse = Schemas['DryRunResponse']
export type MappingCreate = Schemas['MappingCreate']
export type MappingOut = Schemas['MappingOut']
export type JoinKey = Schemas['JoinKey']
export type EdgeCreate = Schemas['EdgeCreate']
export type EdgeUpdate = Schemas['EdgeUpdate']
export type EdgeOut = Schemas['EdgeOut']
export type BatchCreatePoolItem = Schemas['BatchCreatePoolItem']
export type BatchCreatePoolsRequest = Schemas['BatchCreatePoolsRequest']
export type BatchCreatePoolsResponse = Schemas['BatchCreatePoolsResponse']
export type DomainCreate = Schemas['DomainCreate']
export type DomainUpdate = Schemas['DomainUpdate']
export type DomainOut = Schemas['DomainOut']
export type FewShotCreate = Schemas['FewShotCreate']
export type FewShotUpdate = Schemas['FewShotUpdate']
export type FewShotOut = Schemas['FewShotOut']
export type EntityConfigCreate = Schemas['EntityConfigCreate']
export type EntityConfigUpdate = Schemas['EntityConfigUpdate']
export type EntityConfigOut = Schemas['EntityConfigOut']
/* ----------------------------- Phase 3B-2：ModelOps ----------------------------- */
export type PromptMode = Schemas['PromptMode']
export type AnnotationStatus = Schemas['AnnotationStatus']
export type GoldenSplit = Schemas['GoldenSplit']
export type GoldenStatus = Schemas['GoldenStatus']
export type ValidateDslRequest = Schemas['ValidateDslRequest']
export type DslDryRunResponse = Schemas['DslDryRunResponse']
export type AnnotateAuditRequest = Schemas['AnnotateAuditRequest']
export type AnnotateAuditResponse = Schemas['AnnotateAuditResponse']
export type GoldenCaseCreate = Schemas['GoldenCaseCreate']
export type GoldenCaseUpdate = Schemas['GoldenCaseUpdate']
export type GoldenCaseOut = Schemas['GoldenCaseOut']
export type EvalRunRequest = Schemas['EvalRunRequest']
export type EvalRunOut = Schemas['EvalRunOut']
export type EvalRunDetailOut = Schemas['EvalRunDetailOut']
export type EvalRunListResponse = Schemas['EvalRunListResponse']
export type EvalItemOut = Schemas['EvalItemOut']
export type ModelRouteCreate = Schemas['ModelRouteCreate']
export type ModelRouteUpdate = Schemas['ModelRouteUpdate']
export type ModelRouteOut = Schemas['ModelRouteOut']
export type AbMetricRow = Schemas['AbMetricRow']
export type AbMetricsResponse = Schemas['AbMetricsResponse']
export type EngineMode = 'DSL' | 'S2SQL' | 'AUTO'

/** Phase 8：自动记忆回流候选（PENDING 审核收件箱） */
export interface MemoryCandidate {
  memory_id: string
  domain_id: string
  engine_mode: string
  question: string
  schema_summary: string
  dsl_json: Record<string, unknown> | null
  s2sql: string | null
  status: 'PENDING' | 'APPROVED' | 'REJECTED' | string
  source_audit_id?: number | null
  reviewed_by?: string | null
  created_at?: string | null
  [key: string]: unknown
}

export interface MemoryReviewResponse extends MemoryCandidate {
  success: boolean
  shot_id?: string
  few_shot_id?: string
  created?: boolean
}

export type RerunDslRequest = Schemas['RerunDslRequest']
export type DatasourceCreate = Schemas['DatasourceCreate']
export type DatasourceUpdate = Schemas['DatasourceUpdate']
export type DatasourceOut = Schemas['DatasourceOut']
export type DatasourceTestResponse = Schemas['DatasourceTestResponse']
export type RlsRuleCreate = Schemas['RlsRuleCreate']
export type RlsRuleUpdate = Schemas['RlsRuleUpdate']
export type RlsRuleOut = Schemas['RlsRuleOut']
export type SessionCreateRequest = Schemas['SessionCreateRequest']
export type SessionUpdateRequest = Schemas['SessionUpdateRequest']
export type SessionBatchRequest = Schemas['SessionBatchRequest']
export type InspectAndExpandSqlRequest = Schemas['InspectAndExpandSqlRequest']
export type InspectAndExpandSqlResponse = Schemas['InspectAndExpandSqlResponse']
export type SemanticColumnMeta = Schemas['SemanticColumnMeta']
export type SemanticFieldImportResponse = Schemas['SemanticFieldImportResponse']
export type SemanticFieldImportPreviewResponse = Schemas['SemanticFieldImportPreviewResponse']
export type SemanticFieldPreviewColumn = Schemas['SemanticFieldPreviewColumn']
export type BusinessRuleCreate = Schemas['BusinessRuleCreate']
export type BusinessRuleUpdate = Schemas['BusinessRuleUpdate']
export type BusinessRuleRecord = Schemas['BusinessRuleOut']
export type FieldGroupCreate = Schemas['FieldGroupCreate']
export type FieldGroupUpdate = Schemas['FieldGroupUpdate']
export type FieldGroupRecord = Schemas['FieldGroupOut']

export interface SemanticFieldImportActionItem {
  physical_col: string
  action?: string
  recommended_action?: string
  suggested_action?: string
  pool_id?: string | null
  target_pool_id?: string | null
  existing_pool_id?: string | null
  suggested_pool_id?: string | null
  pool_name?: string | null
  comment?: string
  inferred_type?: string
  suggested_role?: string
  ai_visible?: boolean
  is_join_only?: boolean
  group_id?: string | null
  entity_id?: string | null
  [key: string]: unknown
}

/* ----------------------------- Phase 3B-1：治理与血缘 ----------------------------- */
export type AffectedNode = Schemas['AffectedNode']
export type LineageNode = Schemas['LineageNode']
export type LineageEdgeOut = Schemas['LineageEdgeOut']
export type LineageGraphResponse = Schemas['LineageGraphResponse']
export type LineageRebuildResponse = Schemas['LineageRebuildResponse']
export type ImpactAssessmentRequest = Schemas['ImpactAssessmentRequest']
export type ImpactAssessmentResponse = Schemas['ImpactAssessmentResponse']
export type InspectionDialectSummary = Schemas['InspectionDialectSummary']
export type InspectionItemOut = Schemas['InspectionItemOut']
export type InspectionRunOut = Schemas['InspectionRunOut']
export type InspectionRunRequest = Schemas['InspectionRunRequest']
export type InspectionRunListResponse = Schemas['InspectionRunListResponse']
export type InspectionSummaryResponse = Schemas['InspectionSummaryResponse']
export type AlertChannelCreate = Schemas['AlertChannelCreate']
export type AlertChannelUpdate = Schemas['AlertChannelUpdate']
export type AlertChannelOut = Schemas['AlertChannelOut']
export type AlertChannelTestResponse = Schemas['AlertChannelTestResponse']

export interface InspectionObjectRow {
  obj_id: string
  obj_name?: string
  datasource_id?: string
  datasource_name?: string
  dialect?: string
  domain_id?: string
  table_name?: string
  health_status?: string
  health_message?: string | null
  last_inspected_at?: string | null
  [key: string]: unknown
}

export interface DegradedPoolInfo {
  pool_id: string
  pool_name?: string
  pool_desc?: string
  synonyms?: string[]
  domain_id?: string
  reason?: string
  matched_term?: string
  [key: string]: unknown
}

/* ----------------------------- Phase 5A：阶段事件与快捷联想 ----------------------------- */

export interface StageEventPayload {
  step: string
  stage?: string
  message: string
  step_key?: string
  step_index?: number
  title?: string
  status?: 'running' | 'done' | 'branch' | 'error' | string
  summary?: string
  latency_ms?: number
  branch_badge?: string | null
  detail_tags?: string[]
  rewritten_question?: string | null
  recall_trace?: RecallTracePayload | null
  execution_trace?: ExecutionTrace | null
  [key: string]: unknown
}

export type ExecutionStepStatus = 'pending' | 'running' | 'done' | 'branch' | 'error'

export interface ExecutionStep {
  step_key: string
  step_index: number
  title: string
  status: ExecutionStepStatus
  summary: string
  message: string
  latency_ms: number
  branch_badge: string | null
  detail_tags: string[]
  rewritten_question?: string | null
  recall_trace?: RecallTracePayload | null
  started_at?: number
}

export interface SuggestTerm {
  term_type: 'METRIC' | 'FORMULA' | string
  label: string
  pool_id: string
  domain_name: string
  hint: string
}

export interface SuggestTermsResponse {
  items: SuggestTerm[]
}

export interface SessionTurn {
  turn_index: number
  question: string
  dsl: Record<string, unknown> | null
  intent_type: string
  change_notes: string[]
  summary: string
  trace_id: string
  cache_hit: boolean
  created_at: string
}

export interface SessionRecord {
  session_id: string
  user_id: string
  title: string
  active_dsl: Record<string, unknown> | null
  active_question: string | null
  active_turn_index: number | null
  turns: SessionTurn[]
  turn_count: number
  first_question?: string | null
  is_archived?: boolean
  archived_at?: string | null
  is_pinned?: boolean
  deleted_at?: string | null
  created_at: string
  updated_at: string
  success?: boolean
  message?: string
}

export type SessionStatusFilter = 'active' | 'archived' | 'all'
export type SessionBatchAction = 'ARCHIVE' | 'UNARCHIVE' | 'DELETE'

export interface SessionListParams {
  status?: SessionStatusFilter | string
  q?: string
  limit?: number
  offset?: number
}

export interface SessionUpdatePayload {
  title?: string
  is_pinned?: boolean
  is_archived?: boolean
}

export interface SessionBatchRequestPayload {
  session_ids: string[]
  action: SessionBatchAction
}

export interface SessionBatchResponse {
  success: boolean
  action: string
  session_ids: string[]
  updated_count: number
  affected_count?: number
  count?: number
  message?: string
  sessions?: SessionRecord[]
  [key: string]: unknown
}

export interface AlternativeInterpretation {
  label: string
  description?: string
  dsl: Record<string, unknown>
  [key: string]: unknown
}

export interface AppliedFilter {
  pool_id?: string
  pool_name?: string
  agg?: string
  op?: string
  original_values?: unknown[]
  translated_values?: unknown[]
  target?: string
  [key: string]: unknown
}

export interface EditableFilter {
  filter_index?: number
  pool_id?: string
  pool_name?: string
  op?: string
  agg?: string
  value?: unknown[]
  values?: unknown[]
  [key: string]: unknown
}

export interface JoinExplanation {
  source_name: string
  target_name: string
  cardinality: string
  join_type: string
  relation_label: string
  join_keys: string[]
  anti_fanout_enabled: boolean
  time_align_mode: string
  human_text: string
  [key: string]: unknown
}

/* ----------------------------- Phase 7B：值级锚定 / 实体路径 / 角色消歧 ----------------------------- */

export interface EntityPath {
  source_entity: string
  relation_label: string
  target_entity: string
  cardinality?: string
  [key: string]: unknown
}

export interface DictMatch {
  matched_text?: string
  dict_id?: string
  pool_id?: string
  logical_code?: string
  display_label?: string
  [key: string]: unknown
}

export interface MasterRoleOption {
  pool_id: string
  label?: string
  [key: string]: unknown
}

export interface MasterMatch {
  matched_text?: string
  entity_id?: string
  canonical_value?: string
  resolved_pool_id?: string | null
  resolved_role_label?: string | null
  trigger_keyword?: string | null
  ambiguous_roles?: MasterRoleOption[]
  [key: string]: unknown
}

export interface ValueGroundingResult {
  dict_matches?: DictMatch[]
  master_matches?: MasterMatch[]
  [key: string]: unknown
}

export interface RoleClarifyOption {
  pool_id: string
  label: string
  [key: string]: unknown
}

export interface TriggeredBusinessRule {
  rule_id?: string
  rule_name?: string
  rule_type?: string
  type_label?: string
  rule_prompt_text?: string
  filter_expr_json?: Record<string, unknown>
  matched_term?: string | null
  trigger_reason?: string | null
  entity_id?: string | null
  domain_id?: string | null
  [key: string]: unknown
}

export type JoinStrategy =
  | 'SMART_0_JOIN'
  | 'ANCHOR_JOIN'
  | 'MULTI_ENTITY_JOIN'
  | string

export interface RuleEnforcementInfo {
  injected_filters?: Array<Record<string, unknown>>
  existing_rule_filters?: Array<Record<string, unknown>>
  injected_time_range?: Record<string, unknown> | null
  default_time_range?: Record<string, unknown> | null
  [key: string]: unknown
}

export interface CaliberCard {
  sources?: string[]
  source_object_ids?: string[]
  is_downgraded?: boolean
  downgrade_reason?: string | null
  effective_date?: string | null
  time_range?: Record<string, unknown> | null
  applied_filters?: AppliedFilter[]
  rls_scope?: string
  limit?: number
  notes?: string[]
  domain_name?: string | null
  grounding_notes?: string[]
  semi_additive_notes?: string[]
  fanout_protected?: boolean
  pre_agg_objects?: string[]
  pre_agg_group_keys?: Record<string, string[]>
  editable_filters?: EditableFilter[]
  join_explanations?: JoinExplanation[]
  entity_paths?: EntityPath[]
  value_grounding?: ValueGroundingResult | null
  triggered_rules?: TriggeredBusinessRule[]
  join_strategy?: JoinStrategy
  join_strategy_reason?: string | null
  rule_enforcements?: RuleEnforcementInfo | null
  datasource_id?: string
  datasource_name?: string
  dialect?: string
  [key: string]: unknown
}

export interface RagMatchedFieldGroup {
  group_id?: string
  group_name?: string
  entity_id?: string | null
  trigger_keywords?: string[]
  pool_ids?: string[]
  pool_names?: string[]
  matched_term?: string | null
  trigger_reason?: string | null
  description?: string
  [key: string]: unknown
}

export interface ChartSeries {
  name: string
  data_key?: string
  type?: string
  y_axis_index?: number
  [key: string]: unknown
}

export interface ChartAxis {
  index?: number
  name?: string
  position?: string
  type?: string
  [key: string]: unknown
}

export interface ChartSpec {
  chart_type: string
  title: string
  x_axis: string | null
  series: ChartSeries[]
  y_axes: ChartAxis[]
  reason: string
  [key: string]: unknown
}

export interface FavoriteRecord {
  fav_id: string
  user_id: string
  fav_name: string
  question: string
  dsl_json: Record<string, unknown>
  chart_spec_json: ChartSpec | null
  created_at: string
  [key: string]: unknown
}

export interface FavoriteCreatePayload {
  fav_name: string
  question: string
  dsl_json: Record<string, unknown>
  chart_spec_json?: ChartSpec | null
}

/* ----------------------------- Phase 9：异步流式数据总结 ----------------------------- */

export type AggregationScope = 'FULL_MEMORY' | 'FULL_COMPANION_AGG' | 'SAMPLE_TOP_N' | string
export type SummaryMode = 'LLM_VERIFIED' | 'TEMPLATE_FALLBACK' | 'SKIPPED' | string
export type SummaryPhase = 'idle' | 'loading' | 'streaming' | 'done' | 'skipped' | 'error'

export interface MetricExtremeItem {
  entity?: string | null
  value_display?: string
  [key: string]: unknown
}

export interface MetricProfileItem {
  field_name: string
  additive_type?: string
  sum_display?: string | null
  avg_display?: string | null
  min_display?: string | null
  max_display?: string | null
  max_item?: MetricExtremeItem | null
  min_item?: MetricExtremeItem | null
  top3_concentration_display?: string | null
  positive_count?: number | null
  negative_count?: number | null
  over_limit_count?: number | null
  [key: string]: unknown
}

export interface FactPackPayload {
  question?: string
  rls_scope_text: string
  aggregation_scope: AggregationScope
  is_truncated?: boolean
  displayed_rows?: number
  total_rows?: number
  time_basis?: string
  metrics_profile?: MetricProfileItem[]
  valid_number_pool?: string[]
  sample_rows?: Record<string, unknown>[]
  [key: string]: unknown
}

export interface StreamSummaryStartPayload {
  trace_id?: string
  aggregation_scope: AggregationScope
  total_rows: number
  rls_scope_text: string
  is_truncated?: boolean
  [key: string]: unknown
}

export interface StreamSummaryChunkPayload {
  sentence: string
  verified: boolean
}

export interface StreamSummaryDonePayload {
  trace_id?: string
  summary_mode: SummaryMode
  verified: boolean
  latency_ms: number
  rls_scope_text: string
  aggregation_scope: AggregationScope
  is_truncated?: boolean
  [key: string]: unknown
}

export interface SummaryState {
  phase: SummaryPhase
  rlsScopeText: string
  aggregationScope: AggregationScope
  totalRows: number | null
  displayedRows: number | null
  isTruncated: boolean
  summaryMode: SummaryMode
  verified: boolean
  latencyMs: number
  sentences: string[]
  text: string
}

export interface SnapshotRecord {
  snapshot_id: string
  owner_user_id: string
  question: string
  dsl_json: Record<string, unknown> | null
  caliber_card: CaliberCard | null
  caliber_card_json?: CaliberCard | null
  columns: string[]
  columns_json?: string[]
  rows: Record<string, unknown>[]
  rows_json?: Record<string, unknown>[]
  chart_spec: ChartSpec | null
  chart_spec_json?: ChartSpec | null
  summary: string
  summary_text?: string | null
  summary_mode?: string | null
  is_truncated?: boolean
  aggregation_scope?: string | null
  rls_scope_text?: string | null
  analysis_mode: string
  sandbox_code: string | null
  created_at: string
  expires_at: string
  [key: string]: unknown
}

export type SubscriptionChannel = 'mock_webhook' | 'wecom' | 'dingtalk' | 'feishu'

export interface SubscriptionRecord {
  sub_id: string
  owner_user_id: string
  owner_roles?: string[]
  owner_attrs?: Record<string, unknown>
  sub_name: string
  question: string
  dsl_json: Record<string, unknown> | null
  cron_expr: string
  channel_type: string
  webhook_url: string | null
  webhook_url_masked?: string | null
  sign_secret?: string | null
  sign_secret_masked?: string | null
  has_webhook_url?: boolean
  has_sign_secret?: boolean
  is_enabled: boolean
  last_run_at: string | null
  last_status: string | null
  created_at: string
  updated_at: string
  [key: string]: unknown
}

export interface SubscriptionCreatePayload {
  sub_name: string
  question: string
  dsl_json?: Record<string, unknown> | null
  cron_expr: string
  channel_type: string
  webhook_url?: string | null
  sign_secret?: string | null
  is_enabled?: boolean
}

export type SubscriptionUpdatePayload = Partial<SubscriptionCreatePayload>

export interface SubscriptionLogRecord {
  run_id: number
  sub_id: string
  snapshot_id: string | null
  trigger_type: string
  row_count: number
  push_status: string
  error_msg: string | null
  latency_ms: number | null
  executed_at: string
  [key: string]: unknown
}

export interface SubscriptionRunResult {
  success: boolean
  sub_id: string
  trigger_type: string
  run_id: number
  snapshot_id: string | null
  row_count: number
  push_status: string
  error_msg: string | null
  latency_ms: number
  columns?: string[]
  rows?: Record<string, unknown>[]
  chart_spec?: ChartSpec | null
  summary?: string
  log?: SubscriptionLogRecord
  [key: string]: unknown
}

/* ----------------------------- Phase 6B：RAG 索引与召回治理 ----------------------------- */

export type RagVersionBuildRequest = Schemas['RagVersionBuildRequest']
export type RagVersionOut = Schemas['RagVersionOut']
export type RagEvalRunRequest = Schemas['RagEvalRunRequest']
export type RagEvalItemOut = Schemas['RagEvalItemOut']
export type RagEvalRunOut = Schemas['RagEvalRunOut']
export type RagEvalRunDetailOut = Schemas['RagEvalRunDetailOut']
export type RagEvalRunListResponse = Schemas['RagEvalRunListResponse']
export type RagDebugRecallRequest = Schemas['RagDebugRecallRequest']
export type RagDebugRecallResponse = Schemas['RagDebugRecallResponse'] & {
  matched_domains?: Array<Record<string, unknown>>
  triggered_rules?: TriggeredBusinessRule[]
  matched_field_groups?: RagMatchedFieldGroup[]
  filtered_noise_count?: number
}

export interface RagTripletExportParams {
  version_id?: string
  dataset_tag?: string
  max_cases?: number
}

/* ----------------------------- Phase 7A：资产本体 / 标准字典 / 主数据 / 映射反查 ----------------------------- */
export type EntityCreatePayload = Schemas['EntityCreate']
export type EntityUpdatePayload = Schemas['EntityUpdate']
export type EntityRelationCreatePayload = Schemas['EntityRelationCreate']
export type EntityRelationUpdatePayload = Schemas['EntityRelationUpdate']
export type EntityRelationRecord = Schemas['EntityRelationOut']
export type EntityBindingCreatePayload = Schemas['EntityBindingCreate']
export type EntityBindingUpdatePayload = Schemas['EntityBindingUpdate']
export type EntityBindingRecord = Schemas['EntityBindingOut']
export type DictionaryRecord = Schemas['DictionaryOut']
export type DictionaryItemRecord = Schemas['DictionaryItemOut']
export type DictPhysicalOverrideRecord = Schemas['DictPhysicalOverrideOut']
export type DictionaryTranslationPreviewRecord = Schemas['DictionaryTranslationPreview']
export type MasterValueSourceRecord = Schemas['MasterValueSourceOut']
export type MasterAliasRecord = Schemas['MasterAliasOut']
export type MappingOverviewRecord = Schemas['MappingOverviewOut']
export type MappingDatasourceGroupRecord = Schemas['MappingDatasourceGroup']
export type MappingObjectOverviewRecord = Schemas['MappingObjectOverview']
export type MappingEntityBindingRefRecord = Schemas['MappingEntityBindingRef']

export interface EntityBindingView {
  binding_id: number
  entity_id: string
  object_id: string
  object_name?: string | null
  datasource_id: string
  binding_role: string
  business_key_col: string
  grain_cols?: string[]
  health_status?: string | null
  created_at?: string | null
  [key: string]: unknown
}

export interface EntityDatasourceBucket {
  datasource_id: string
  dialect?: string | null
  ds_name?: string | null
  anchor: EntityBindingView[]
  snapshots: EntityBindingView[]
  wide_copies: EntityBindingView[]
}

export type EntityRecord = Omit<Schemas['EntityOut'], 'bindings' | 'datasource_buckets'> & {
  bindings?: EntityBindingView[]
  datasource_buckets?: EntityDatasourceBucket[]
}

export interface MappingOverviewQuery {
  datasource_id?: string
}

export interface DictionaryPreviewPayload {
  text_or_code: string
  datasource_id?: string | null
  object_id?: string | null
}

export interface MasterAliasPayload {
  entity_id?: string
  alias_text: string
  canonical_value: string
}

export interface MasterAliasBatchPayload {
  entity_id?: string
  items?: Array<{ alias_text: string; canonical_value: string }>
  aliases?: Record<string, string> | Array<Record<string, string>> | string
  text?: string
  [key: string]: unknown
}

export interface MasterValueSyncResult extends MasterValueSourceRecord {
  success: boolean
  status: string
  index_name: string
  indexed_count: number
  value_count: number
  alias_count: number
  [key: string]: unknown
}
